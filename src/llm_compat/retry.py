from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from typing import TypeVar

import httpx

from .errors import (
    ContentPolicyError,
    FatalError,
    RetryableError,
    TimeoutError,
    TruncationError,
    classify_error,
)

logger = logging.getLogger(__name__)

T = TypeVar("T")

_NO_RETRY_TYPES = (TimeoutError, TruncationError, ContentPolicyError)


def _get_retry_after(exc: Exception) -> float | None:
    if isinstance(exc, httpx.HTTPStatusError):
        val = exc.response.headers.get("Retry-After")
        if val:
            try:
                return float(val)
            except ValueError:
                pass
    return None


def _check_retry_deadline(exc: Exception, elapsed: float, total_timeout: float) -> None:
    if elapsed >= total_timeout:
        raise RetryableError(f"Total timeout ({total_timeout}s) exceeded: {exc}") from exc


def _retry_delay(
    exc: Exception,
    attempt: int,
    *,
    max_retries: int,
    base_delay: float,
    max_delay: float,
    jitter: float,
    elapsed: float,
    total_timeout: float,
) -> float:
    """Return the full wait before a retry, or raise the terminal error."""
    error_cls = classify_error(exc)
    if error_cls is FatalError or issubclass(error_cls, _NO_RETRY_TYPES):
        raise error_cls(str(exc)) from exc
    if attempt >= max_retries:
        raise RetryableError(f"Max retries ({max_retries}) exceeded: {exc}") from exc

    _check_retry_deadline(exc, elapsed, total_timeout)
    delay = _get_retry_after(exc)
    if delay is None:
        delay = min(base_delay * (2**attempt), max_delay) * jitter
    _check_retry_deadline(exc, elapsed + delay, total_timeout)
    return delay


async def async_retry_call(
    fn: Callable[..., Awaitable[T]],
    *,
    max_retries: int = 3,
    base_delay: float = 1.0,
    max_delay: float = 60.0,
    total_timeout: float = 300.0,
) -> T:
    start = time.monotonic()

    for attempt in range(max_retries + 1):
        try:
            return await fn()
        except Exception as exc:
            delay = _retry_delay(
                exc, attempt, max_retries=max_retries, base_delay=base_delay,
                max_delay=max_delay, jitter=0.5 + random.random(),
                elapsed=time.monotonic() - start, total_timeout=total_timeout,
            )
            logger.warning(
                "Attempt %d/%d failed: %s. Retrying in %.2fs...",
                attempt + 1,
                max_retries + 1,
                exc,
                delay,
            )
            await asyncio.sleep(delay)
            _check_retry_deadline(exc, time.monotonic() - start, total_timeout)

    raise RetryableError("Unexpected retry loop exit")


def sync_retry_call(
    fn: Callable[..., T],
    *,
    max_retries: int = 3,
    base_delay: float = 1.0,
    max_delay: float = 60.0,
    total_timeout: float = 300.0,
) -> T:
    start = time.monotonic()

    for attempt in range(max_retries + 1):
        try:
            return fn()
        except Exception as exc:
            delay = _retry_delay(
                exc, attempt, max_retries=max_retries, base_delay=base_delay,
                max_delay=max_delay, jitter=0.5 + random.random(),
                elapsed=time.monotonic() - start, total_timeout=total_timeout,
            )
            logger.warning(
                "Attempt %d/%d failed: %s. Retrying in %.2fs...",
                attempt + 1,
                max_retries + 1,
                exc,
                delay,
            )
            time.sleep(delay)
            _check_retry_deadline(exc, time.monotonic() - start, total_timeout)

    raise RetryableError("Unexpected retry loop exit")
