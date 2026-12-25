from __future__ import annotations

import asyncio
import logging
import math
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
                delay = float(val)
                if math.isfinite(delay) and delay >= 0:
                    return delay
            except ValueError:
                pass
    return None


def _check_retry_deadline(exc: Exception | None, elapsed: float, total_timeout: float) -> None:
    if elapsed >= total_timeout:
        detail = f": {exc}" if exc is not None else ""
        raise RetryableError(f"Total timeout ({total_timeout}s) exceeded{detail}") from exc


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
    async def call(_check_deadline: Callable[[], None]) -> T:
        """Run a public retry callback without a request-layer deadline check.

        Returns:
            The callback result.
        """
        return await fn()

    return await _async_retry_call(
        call, max_retries=max_retries, base_delay=base_delay,
        max_delay=max_delay, total_timeout=total_timeout,
    )


async def _async_retry_call(
    fn: Callable[[Callable[[], None]], Awaitable[T]],
    *,
    max_retries: int,
    base_delay: float,
    max_delay: float,
    total_timeout: float,
) -> T:
    """Run an async callback with a check for the shared retry deadline.

    Args:
        fn: Callback receiving a deadline check for use after waiting.
        max_retries: Maximum retries after the first attempt.
        base_delay: Initial exponential backoff in seconds.
        max_delay: Maximum exponential backoff before jitter, in seconds.
        total_timeout: Retry budget in seconds.

    Returns:
        The callback result.
    """
    start = time.monotonic()
    last_error: Exception | None = None
    expired_in_request = False

    def check_deadline() -> None:
        """Raise if a waiting request has exhausted this call's retry budget.

        Raises:
            RetryableError: The shared retry deadline has expired.
        """
        nonlocal expired_in_request
        elapsed = time.monotonic() - start
        expired_in_request = elapsed >= total_timeout
        _check_retry_deadline(last_error, elapsed, total_timeout)

    for attempt in range(max_retries + 1):
        try:
            return await fn(check_deadline)
        except Exception as exc:
            if expired_in_request:
                raise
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
            last_error = exc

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
